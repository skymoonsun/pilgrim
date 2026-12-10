"""Product URL discovery for catalog crawls.

Three ways a store's catalogue is found:

- :class:`SitemapDiscovery` — sitemap files (an index is followed); the
  product URLs are filtered with include/exclude patterns.
- :class:`ShopifyDiscovery` — a Shopify shop's public ``/products.json``
  pages; these carry the prices too, so no product page is fetched.
- :class:`LinkDiscovery` — no sitemap: start pages plus every product link
  found on the product pages crawled (the crawl itself is the discovery).

The functions take a ``fetch`` coroutine (``url -> FetchResult``) so they
are tested without the network.
"""

from __future__ import annotations

import gzip
import html as html_lib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class FetchResult:
    url: str
    status: int
    body: bytes
    error: str | None = None
    blocked: bool = False
    #: Charset the server declared (``None``: UTF-8).
    encoding: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.blocked and 200 <= self.status < 300

    def text(self) -> str:
        data = self.body
        if data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except OSError:
                pass
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        try:
            return data.decode(self.encoding or "utf-8", "replace")
        except LookupError:
            return data.decode("utf-8", "replace")


Fetch = Callable[[str], Awaitable[FetchResult]]


class DiscoveryError(Exception):
    """The catalogue could not be listed (nothing usable came back)."""


def _compile(patterns: tuple[str, ...]) -> list[re.Pattern[str]]:
    return [re.compile(p) for p in patterns]


@dataclass(frozen=True)
class SitemapDiscovery:
    urls: tuple[str, ...]
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    #: For a sitemap index: only children whose URL matches (``None`` = all).
    child_include: str | None = None
    max_files: int = 60

    def wanted(self, url: str) -> bool:
        if self.include and not any(p.search(url) for p in _compile(self.include)):
            return False
        return not any(p.search(url) for p in _compile(self.exclude))


@dataclass(frozen=True)
class ShopifyDiscovery:
    base_url: str
    page_size: int = 250
    max_pages: int = 200


@dataclass(frozen=True)
class LinkDiscovery:
    start_urls: tuple[str, ...]
    #: Product page URLs (absolute, after normalisation) match this.
    product_pattern: str
    #: Optional canonical form: ``re.sub(normalise[0], normalise[1], url)``.
    normalise: tuple[str, str] | None = None
    max_new_per_page: int = 60


Discovery = SitemapDiscovery | ShopifyDiscovery | LinkDiscovery

_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", re.S | re.I)


def sitemap_locs(text: str) -> tuple[bool, list[str]]:
    """``(is_index, locations)`` of one sitemap file."""
    is_index = bool(re.search(r"<sitemapindex[\s>]", text[:2000], re.I))
    if is_index:
        blocks = re.findall(r"<sitemap>(.*?)</sitemap>", text, re.S | re.I)
        locs = [m.group(1) for b in blocks if (m := _LOC.search(b))]
    else:
        blocks = re.findall(r"<url>(.*?)</url>", text, re.S | re.I)
        if blocks:
            locs = [m.group(1) for b in blocks if (m := _LOC.search(b))]
        else:
            locs = _LOC.findall(text)
    return is_index, [html_lib.unescape(loc).strip() for loc in locs if loc.strip()]


async def discover_sitemap(spec: SitemapDiscovery, fetch: Fetch) -> list[str]:
    """Product URLs of every sitemap in ``spec`` (deduplicated, in order)."""
    queue = list(spec.urls)
    seen_files: set[str] = set()
    found: dict[str, None] = {}
    child_pattern = re.compile(spec.child_include) if spec.child_include else None
    failures: list[str] = []
    while queue and len(seen_files) < spec.max_files:
        url = queue.pop(0)
        if url in seen_files:
            continue
        seen_files.add(url)
        result = await fetch(url)
        if not result.ok:
            failures.append(f"{url}: {result.error or result.status}")
            continue
        is_index, locs = sitemap_locs(result.text())
        if is_index:
            queue.extend(
                loc for loc in locs if child_pattern is None or child_pattern.search(loc)
            )
            continue
        for loc in locs:
            if spec.wanted(loc):
                found.setdefault(loc, None)
    if not found:
        raise DiscoveryError(
            "no product URL found in the sitemaps"
            + (f" ({'; '.join(failures[:3])})" if failures else "")
        )
    if failures:
        logger.warning("Sitemap files failed: %s", failures[:5])
    return list(found)


async def discover_shopify(spec: ShopifyDiscovery, fetch: Fetch) -> list[dict[str, Any]]:
    """Every product object of a Shopify shop's ``/products.json`` pages."""
    products: list[dict[str, Any]] = []
    base = spec.base_url.rstrip("/")
    for page in range(1, spec.max_pages + 1):
        result = await fetch(f"{base}/products.json?limit={spec.page_size}&page={page}")
        if not result.ok:
            if page == 1:
                raise DiscoveryError(
                    f"products.json page 1: {result.error or result.status}"
                )
            raise DiscoveryError(
                f"products.json page {page}: {result.error or result.status} "
                "(a partial catalogue is not used)"
            )
        try:
            batch = json.loads(result.text()).get("products") or []
        except (ValueError, AttributeError) as exc:
            raise DiscoveryError(f"products.json page {page}: not JSON ({exc})") from exc
        if not batch:
            break
        products.extend(p for p in batch if isinstance(p, dict))
        if len(batch) < spec.page_size:
            break
    if not products:
        raise DiscoveryError("products.json listed no product")
    return products


def page_links(spec: LinkDiscovery, page_url: str, text: str) -> list[str]:
    """Product links of one page (absolute, normalised, deduplicated)."""
    pattern = re.compile(spec.product_pattern)
    origin = re.match(r"^(https?://[^/]+)", page_url)
    out: dict[str, None] = {}
    for href in re.findall(r'href\s*=\s*"([^"#]+)"', text):
        href = html_lib.unescape(href).strip()
        if href.startswith("/") and origin:
            href = origin.group(1) + href
        if spec.normalise:
            href = re.sub(spec.normalise[0], spec.normalise[1], href)
        if pattern.search(href):
            out.setdefault(href, None)
        if len(out) >= spec.max_new_per_page:
            break
    return list(out)


@dataclass
class DiscoveryOutcome:
    """What a discovery step produced for the run."""

    urls: list[str] = field(default_factory=list)
    shopify_products: list[dict[str, Any]] = field(default_factory=list)
