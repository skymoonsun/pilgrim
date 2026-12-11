"""The normalised product a store profile reads from one page."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

#: Platform keys the feed reader (keytickr-core) knows.
DRM_KEYS: frozenset[str] = frozenset(
    {
        "steam",
        "epic",
        "gog",
        "ubisoft",
        "ea",
        "rockstar",
        "battlenet",
        "microsoft",
        "other_pc",
        "xbox",
        "psn",
        "nintendo",
    }
)


#: URL (and item key) suffix of a product read from a store's listing page,
#: not its own page: ``https://store/product/x/#listing``.
LISTING_SUFFIX = "#listing"


@dataclass
class CatalogProduct:
    """One product page (or one JSON catalogue entry) of a store.

    ``title`` is the store's own product name; ``name`` is the game's name
    without the platform/key/region words the store adds, for matching.
    ``skip`` is set when the page is not something we list (a top-up, an
    account, an unknown platform...); such rows stay out of the feed.
    """

    url: str
    title: str | None = None
    name: str | None = None
    external_id: str | None = None
    price: Decimal | None = None
    original_price: Decimal | None = None
    currency: str | None = None
    in_stock: bool | None = None
    image: str | None = None
    drm: str | None = None
    region: str | None = None
    product_type: str | None = None
    offer_type: str | None = None
    app_id: str | None = None
    gtin: str | None = None
    skip: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def rejected(self, reason: str) -> CatalogProduct:
        """Mark the product as not listed (first reason wins)."""
        if self.skip is None:
            self.skip = reason
        return self

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        for key in ("price", "original_price"):
            if out[key] is not None:
                out[key] = str(out[key])
        return out


_WS = re.compile(r"\s+")


def tidy(text: str | None) -> str | None:
    """Collapse whitespace; empty → ``None``."""
    if text is None:
        return None
    out = _WS.sub(" ", str(text).replace(" ", " ")).strip()
    return out or None


def strip_patterns(name: str | None, patterns: list[re.Pattern[str]]) -> str | None:
    """Apply ``patterns`` (removed, in order, repeated until stable)."""
    if name is None:
        return None
    out = name
    for _ in range(3):
        before = out
        for pattern in patterns:
            out = pattern.sub("", out).strip(" -–—|:,")
        if out == before:
            break
    return tidy(out)
