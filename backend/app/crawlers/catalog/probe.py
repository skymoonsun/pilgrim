"""Try store profiles against the live shops without touching the database.

Run inside a worker container::

    python -m app.crawlers.catalog.probe dlgamer indiegala --pages 4

For each store: discovery (how many product URLs / Shopify products) and
a few product pages parsed, one line per offer.  Requests keep the store's
delay, so a probe is as gentle as a crawl.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time

from app.crawlers.catalog.discovery import (
    DiscoveryError,
    LinkDiscovery,
    ShopifyDiscovery,
    SitemapDiscovery,
    discover_shopify,
    discover_sitemap,
    page_links,
)
from app.crawlers.catalog.product import CatalogProduct
from app.crawlers.catalog.profiles import PROFILES


def _line(p: CatalogProduct) -> str:
    state = f"SKIP {p.skip}" if p.skip else "OK"
    return (
        f"    {state:<34} {str(p.price):>9} {p.currency or '-':<3} {p.drm or '-':<9} "
        f"{p.region or '-':<6} {p.product_type or '-':<4} {p.offer_type or '-':<4} "
        f"{(p.name or p.title or '')[:60]}"
    )


async def probe(slug: str, pages: int, seed: int) -> bool:
    from app.services.catalog_service import scrapling_fetch

    profile = PROFILES[slug]
    fetch = scrapling_fetch(profile, profile.delay_seconds)
    spec = profile.discovery
    started = time.monotonic()
    print(f"== {slug} ({profile.name})", flush=True)
    try:
        if isinstance(spec, ShopifyDiscovery):
            products = await discover_shopify(spec, fetch)
            print(f"  products.json: {len(products)} products ({time.monotonic() - started:.0f} s)")
            rows = [r for prod in products for r in profile.parse_shopify(prod, profile.base_url)]  # type: ignore[misc]
            ok = [r for r in rows if not r.skip]
            print(f"  offers: {len(ok)} listed, {len(rows) - len(ok)} skipped")
            for row in random.Random(seed).sample(rows, min(len(rows), pages * 3)):
                print(_line(row))
            return bool(ok)
        if isinstance(spec, SitemapDiscovery):
            urls = await discover_sitemap(spec, fetch)
        elif isinstance(spec, LinkDiscovery):
            urls = []
            for start in spec.start_urls[:3]:
                result = await fetch(start)
                if result.ok:
                    urls.extend(page_links(spec, start, result.text()))
            urls = list(dict.fromkeys(urls))
            if not urls:
                raise DiscoveryError("no product link on the first start pages")
        else:  # pragma: no cover - every profile has one of the three
            raise DiscoveryError(f"unknown discovery {type(spec).__name__}")
    except DiscoveryError as exc:
        print(f"  DISCOVERY FAILED: {exc}")
        return False
    print(f"  product URLs: {len(urls)} ({time.monotonic() - started:.0f} s)")
    listed = 0
    for url in random.Random(seed).sample(urls, min(len(urls), pages)):
        result = await fetch(url)
        if not result.ok:
            reason = "blocked" if result.blocked else (result.error or "")
            print(f"  {url} -> HTTP {result.status} {reason}")
            continue
        rows = profile.parse_page(url, result.text())  # type: ignore[misc]
        print(f"  {url}")
        for row in rows:
            listed += 0 if row.skip else 1
            print(_line(row))
    return listed > 0


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slugs", nargs="*", help="store slugs (default: all)")
    parser.add_argument("--pages", type=int, default=4, help="product pages per store")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    slugs = args.slugs or list(PROFILES)
    unknown = [s for s in slugs if s not in PROFILES]
    if unknown:
        parser.error(f"unknown store(s): {', '.join(unknown)}; known: {', '.join(PROFILES)}")
    results = {}
    for slug in slugs:
        results[slug] = await probe(slug, args.pages, args.seed)
    print("\nsummary: " + ", ".join(f"{s}={'ok' if v else 'NO OFFER'}" for s, v in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
